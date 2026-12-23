"""Tests for model_info lookup functionality."""

import contextlib
import re
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from inspect_ai.model import (
    Model,
    ModelAPI,
    ModelInfo,
    get_model,
    get_model_info,
    set_model_info,
)
from inspect_ai.model._compaction._compaction import DEFAULT_CONTEXT_WINDOW
from inspect_ai.model._generate_config import GenerateConfig
from inspect_ai.model._model_data.model_data import ModelCost
from inspect_ai.model._model_info import (
    _get_model_info_direct,
    clear_model_info_cache,
    get_model_input_budget,
    get_model_input_tokens,
    set_model_cost,
)
from inspect_ai.model._registry import modelapi


class _TestModelAPI(ModelAPI):
    async def generate(self, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError


@modelapi("noload")
def noload() -> type[ModelAPI]:
    """A registered provider whose constructor loads nothing (no weights)."""

    class NoLoadModelAPI(ModelAPI):
        async def generate(self, *args: Any, **kwargs: Any) -> Any:
            raise NotImplementedError

    return NoLoadModelAPI


@pytest.fixture(autouse=True)
def reset_cache():
    """Reset the model info cache before each test."""
    clear_model_info_cache()
    yield
    clear_model_info_cache()


class TestGetModelInfo:
    """Tests for get_model_info function."""

    def test_known_anthropic_model(self):
        """Test lookup of a known Anthropic model."""
        info = get_model_info("anthropic/claude-sonnet-4")
        assert info is not None
        assert info.context_length is not None
        assert info.context_length > 0
        assert info.organization == "Anthropic"

    def test_known_openai_model(self):
        """Test lookup of a known OpenAI model."""
        info = get_model_info("openai/gpt-4o")
        assert info is not None
        assert info.context_length is not None
        assert info.organization == "OpenAI"

    def test_gpt_6_astra_model_info(self):
        info = get_model_info("openai/gpt-6-astra")
        assert info is not None
        assert info.context_length == 1050000
        assert info.output_tokens == 128000
        assert info.input_tokens == 922000
        assert info.reasoning is True
        assert info.knowledge_cutoff_date == date(2026, 4, 30)

    @pytest.mark.parametrize(
        "model_name,display_name,knowledge_cutoff",
        [
            ("gpt-6-sol", "GPT-6 Sol", date(2026, 4, 20)),
            ("gpt-6-luna", "GPT-6 Luna", date(2026, 5, 18)),
        ],
    )
    def test_gpt_6_sol_luna_model_info(
        self, model_name, display_name, knowledge_cutoff
    ):
        info = get_model_info(f"openai/{model_name}")
        assert info is not None
        assert info.model == display_name
        assert info.context_length == 1050000
        assert info.output_tokens == 128000
        assert info.input_tokens == 922000
        assert info.reasoning is True
        assert info.reasoning_effort_default == "medium"
        assert info.knowledge_cutoff_date == knowledge_cutoff
        assert info.release_date == date(2026, 9, 22)

    @pytest.mark.parametrize(
        "model_name,display_name,knowledge_cutoff,release_date",
        [
            ("gpt-6.1-sol", "GPT-6.1 Sol", date(2026, 4, 30), date(2026, 9, 29)),
            ("gpt-6.1-terra", "GPT-6.1 Terra", date(2026, 6, 1), date(2026, 10, 26)),
        ],
    )
    def test_gpt_6_1_model_info(
        self, model_name, display_name, knowledge_cutoff, release_date
    ):
        info = get_model_info(f"openai/{model_name}")
        assert info is not None
        assert info.model == display_name
        assert info.context_length == 1050000
        assert info.output_tokens == 128000
        assert info.input_tokens == 922000
        assert info.reasoning is True
        assert info.reasoning_effort_default == "medium"
        assert info.knowledge_cutoff_date == knowledge_cutoff
        assert info.release_date == release_date

    @pytest.mark.parametrize(
        "model_name,display_name,knowledge_cutoff",
        [
            ("gpt-6.2-astra", "GPT-6.2 Astra", date(2026, 5, 18)),
            ("gpt-6.2-sol", "GPT-6.2 Sol", date(2026, 6, 1)),
        ],
    )
    def test_gpt_6_2_model_info(self, model_name, display_name, knowledge_cutoff):
        info = get_model_info(f"openai/{model_name}")
        assert info is not None
        assert info.model == display_name
        assert info.context_length == 1050000
        assert info.output_tokens == 128000
        assert info.input_tokens == 922000
        assert info.reasoning is True
        # OpenAI doesn't document a default effort for GPT-6.2
        assert info.reasoning_effort_default is None
        assert info.knowledge_cutoff_date == knowledge_cutoff
        assert info.release_date == date(2026, 11, 17)

    def test_gpt_6_3_astra_model_info(self) -> None:
        info = get_model_info("openai/gpt-6.3-astra")
        assert info is not None
        assert info.model == "GPT-6.3 Astra"
        assert info.context_length == 1050000
        assert info.output_tokens == 128000
        assert info.input_tokens == 922000
        assert info.reasoning is True
        assert info.reasoning_effort_default == "medium"
        assert info.knowledge_cutoff_date == date(2026, 5, 18)
        assert info.release_date == date(2026, 12, 11)

    def test_known_kimi_model(self):
        """Test lookup of a known Moonshot AI Kimi model."""
        info = get_model_info("moonshotai/kimi-k3")
        assert info is not None
        assert info.organization == "Moonshot AI"
        assert info.context_length == 1048576
        assert info.output_tokens == 1048576
        assert info.reasoning is True
        assert info.reasoning_effort_default == "max"

    def test_kimi_via_moonshot_provider(self):
        """Test lookup via the moonshot provider prefix."""
        info = get_model_info("moonshot/kimi-k3")
        assert info is not None
        assert info.organization == "Moonshot AI"
        assert info.context_length == 1048576

    @pytest.mark.parametrize(
        "model,display_name",
        [
            ("kimi-k3.1-pro", "Kimi K3.1 Pro"),
            ("kimi-k3.1-pro-highspeed", "Kimi K3.1 Pro Highspeed"),
            ("kimi-k3.2-flash", "Kimi K3.2 Flash"),
        ],
    )
    def test_known_kimi_k3_series_models(self, model, display_name):
        """Later K3-series models resolve to their own entry, not Kimi K3."""
        info = get_model_info(f"moonshot/{model}")
        assert info is not None
        assert info.organization == "Moonshot AI"
        assert info.model == display_name
        assert info.context_length == 1048576
        assert info.output_tokens == 1048576
        assert info.reasoning is True
        assert info.reasoning_effort_default == "max"

    def test_kimi_org_detection_on_hosting_provider(self):
        """Test kimi-* org detection for hosting providers (e.g. azureai)."""
        info = get_model_info("azureai/kimi-k3")
        assert info is not None
        assert info.organization == "Moonshot AI"
        assert info.context_length == 1048576

    @pytest.mark.parametrize("model", ["mistral-large-4", "mistral-large-4-0"])
    def test_known_mistral_large_4_model(self, model):
        """Test lookup of Mistral Large 4 and its alias."""
        info = get_model_info(f"mistral/{model}")
        assert info is not None
        assert info.organization == "Mistral"
        assert info.model == "Mistral Large 4"
        assert info.context_length == 1048576

    @pytest.mark.parametrize(
        "model,display_name",
        [
            ("mistral-5-flash", "Mistral 5 Flash"),
            ("mistral-5-0-flash", "Mistral 5 Flash"),
            ("mistral-5-nano", "Mistral 5 Nano"),
            ("mistral-5-0-nano", "Mistral 5 Nano"),
        ],
    )
    def test_known_mistral_5_model(self, model, display_name):
        """Test lookup of the Mistral 5 models and their aliases."""
        info = get_model_info(f"mistral/{model}")
        assert info is not None
        assert info.model == display_name
        assert info.context_length == 1048576
        assert info.output_tokens == 262144
        assert info.reasoning_effort_default == "high"

    def test_known_deepseek_v4_model(self):
        """Test lookup of a known DeepSeek V4 model."""
        info = get_model_info("deepseek/deepseek-v4-pro")
        assert info is not None
        assert info.organization == "DeepSeek"
        assert info.context_length == 1048576
        assert info.output_tokens == 393216
        assert info.reasoning is True
        assert info.reasoning_effort_default == "high"

    def test_known_deepseek_flash_model(self):
        """Test lookup of DeepSeek-V4.1-Flash (`deepseek-flash`)."""
        info = get_model_info("deepseek/deepseek-flash")
        assert info is not None
        assert info.organization == "DeepSeek"
        assert info.model == "V4.1 Flash"
        assert info.release_date == date(2026, 9, 10)
        assert info.context_length == 1048576
        assert info.output_tokens == 393216
        assert info.reasoning is True
        assert info.reasoning_effort_default == "high"

    def test_deepseek_v4_flash_snapshot(self):
        """Test lookup of a DeepSeek V4 Flash versioned snapshot."""
        info = get_model_info("deepseek/DeepSeek-V4-Flash-0731")
        assert info is not None
        assert info.organization == "DeepSeek"
        assert info.snapshot == "0731"

    def test_deepseek_org_detection_on_hosting_provider(self):
        """Test deepseek-* org detection for hosting providers (e.g. azureai)."""
        info = get_model_info("azureai/deepseek-v4-flash")
        assert info is not None
        assert info.organization == "DeepSeek"
        assert info.context_length == 1048576

    @pytest.mark.parametrize(
        "model_name",
        [
            "amazon/ergo-1.0",
            "bedrock/global.amazon.ergo-1.0",
            "bedrock/us.amazon.ergo-1.0",
            "openrouter/amazon/ergo-1.0",
            "openai-api/ergo/global.amazon.ergo-1.0",
            "openai-api/ergo/us.amazon.ergo-1.0",
        ],
    )
    def test_known_amazon_ergo_model(
        self, model_name: str, monkeypatch: pytest.MonkeyPatch
    ):
        """Test lookup of Amazon Ergo 1.0 by name and through each provider."""
        if model_name.startswith("bedrock/"):
            pytest.importorskip("aiobotocore")
        monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
        monkeypatch.setenv("ERGO_API_KEY", "test-key")
        monkeypatch.setenv("ERGO_BASE_URL", "https://example.com/v1")
        info = get_model_info(
            model_name if model_name == "amazon/ergo-1.0" else get_model(model_name)
        )
        assert info is not None
        assert info.organization == "Amazon"
        assert info.model == "Ergo 1.0"
        assert info.release_date == date(2026, 12, 1)
        assert info.context_length == 1048576
        assert info.output_tokens == 131072
        assert info.reasoning is True

    def test_unknown_model_returns_none(self):
        """Test that unknown models return None."""
        info = get_model_info("unknown-provider/unknown-model-xyz")
        assert info is None

    def test_set_model_info_family(self):
        """Test that set_model_info with family is retrievable."""
        set_model_info("custom/aliased-model", ModelInfo(family="gpt-5"))
        info = get_model_info("custom/aliased-model")
        assert info is not None
        assert info.family == "gpt-5"

    def test_model_family_does_not_instantiate_provider(self, monkeypatch):
        """Unknown model-family lookups must not recursively resolve a provider."""

        def fail_provider_resolution(*args: Any, **kwargs: Any) -> None:
            raise AssertionError("model_family() attempted provider resolution")

        monkeypatch.setattr(
            "inspect_ai.model._model.get_model", fail_provider_resolution
        )
        api = _TestModelAPI("unknown-provider/custom-alias")
        assert api.model_family() == "unknown-provider/custom-alias"

    def test_direct_lookup_does_not_poison_provider_resolved_lookup(self, monkeypatch):
        """A direct miss must not prevent normal lookup from resolving a provider."""

        class _ResolvedModel:
            def canonical_name(self) -> str:
                return "resolved-provider/resolved-model"

        resolved_info = ModelInfo(family="resolved-family")
        set_model_info("resolved-provider/resolved-model", resolved_info)
        monkeypatch.setattr(
            "inspect_ai.model._model.get_model",
            lambda *args, **kwargs: _ResolvedModel(),
        )

        assert _get_model_info_direct("unknown-provider/nonmatching-alias") is None
        assert get_model_info("unknown-provider/nonmatching-alias") is resolved_info

    def test_case_insensitive_lookup(self):
        """Test that model name lookups are case-insensitive.

        Note: Provider names (e.g., 'anthropic') are case-sensitive as they
        must match the registered provider. The case-insensitive matching
        applies to the model name portion.
        """
        # Get with correct case
        info_correct = get_model_info("anthropic/claude-sonnet-4")
        assert info_correct is not None

        # Get with different case in model name (provider must be lowercase)
        info_upper = get_model_info("anthropic/Claude-Sonnet-4")
        assert info_upper is not None
        assert info_upper.context_length == info_correct.context_length

        # Mixed case in model name
        info_mixed = get_model_info("anthropic/CLAUDE-SONNET-4")
        assert info_mixed is not None
        assert info_mixed.context_length == info_correct.context_length

    def test_claude_opus_4_6_context_length(self):
        """Test that Claude Opus 4.6 has 1MM context window."""
        info = get_model_info("anthropic/claude-opus-4-6")
        assert info is not None
        assert info.context_length == 1_000_000

    def test_kimi_k3_context_length(self):
        """Test that Kimi K3 resolves via a gateway provider with 1MM context window."""
        info = get_model_info("cloudflare/moonshotai/kimi-k3")
        assert info is not None
        assert info.organization == "Moonshot AI"
        assert info.context_length == 1048576
        assert info.reasoning is True

    def test_claude_sonnet_4_6_context_length(self):
        """Test that Claude Sonnet 4.6 has 1MM context window."""
        info = get_model_info("anthropic/claude-sonnet-4-6")
        assert info is not None
        assert info.context_length == 1_000_000

    def test_underscore_hyphen_normalization(self):
        """Test that underscores and hyphens are treated equivalently."""
        # Look up with hyphen
        info_hyphen = get_model_info("anthropic/claude-sonnet-4")
        assert info_hyphen is not None

        # Look up with underscore
        info_underscore = get_model_info("anthropic/claude_sonnet_4")
        assert info_underscore is not None
        assert info_underscore.context_length == info_hyphen.context_length


class TestSetModelInfo:
    """Tests for set_model_info function."""

    def test_set_custom_model(self):
        """Test setting custom model info.

        Note: The key should be in canonical form (org/model) as it will be
        looked up after resolving the model's canonical name.
        """
        custom_info = ModelInfo(
            context_length=64000,
            output_tokens=8192,
            organization="Custom Org",
            model="Custom Model",
        )
        # Register with canonical name format (org/model)
        set_model_info("meta-llama/custom-model", custom_info)

        # Look up via Together (which will resolve to canonical name)
        info = get_model_info("together/meta-llama/custom-model")
        assert info is not None
        assert info.context_length == 64000
        assert info.output_tokens == 8192
        assert info.organization == "Custom Org"
        assert info.model == "Custom Model"

    def test_custom_overrides_builtin(self):
        """Test that custom model info overrides built-in info."""
        # First verify the built-in value
        builtin_info = get_model_info("anthropic/claude-sonnet-4")
        assert builtin_info is not None
        original_context = builtin_info.context_length

        # Override with custom info
        set_model_info(
            "anthropic/claude-sonnet-4",
            ModelInfo(context_length=999999),
        )

        # Custom should take precedence
        info = get_model_info("anthropic/claude-sonnet-4")
        assert info is not None
        assert info.context_length == 999999
        assert info.context_length != original_context

    def test_set_minimal_model_info(self):
        """Test setting model info with only context_length."""
        # Register with canonical name format (use a HuggingFace-style name)
        set_model_info("test-org/minimal-model", ModelInfo(context_length=16000))

        # Look up via Together (which will resolve to canonical name)
        info = get_model_info("together/test-org/minimal-model")
        assert info is not None
        assert info.context_length == 16000
        assert info.organization is None
        assert info.model is None


class TestModelInfoFields:
    """Tests for ModelInfo field access."""

    def test_context_length_is_numeric(self):
        """Test that context_length values are numeric."""
        info = get_model_info("anthropic/claude-sonnet-4")
        assert info is not None
        assert isinstance(info.context_length, (int, float))

    def test_all_known_providers_have_context_length(self):
        """Test that major providers have context_length set."""
        test_models = [
            "anthropic/claude-sonnet-4",
            "openai/gpt-4o",
            "openai/gpt-5.3-chat",
            "openai/gpt-5.4-mini",
            "openai/gpt-5.4-nano",
            "google/gemini-2.5-flash-preview-05-20",
            "google/gemini-2.5-flash-lite",
            "google/gemini-3-flash-preview",
            "google/gemini-3.1-flash-image-preview",
            "google/gemini-3.1-flash-lite",
        ]

        for model in test_models:
            info = get_model_info(model)
            if info is not None:  # Model may not exist in database
                assert info.context_length is not None, f"{model} has no context_length"
                assert info.context_length > 0, f"{model} has invalid context_length"


class TestModelDataConsistency:
    """Consistency checks across the model data YAML files."""

    def test_colliding_lookup_keys_agree_across_files(self) -> None:
        """Entries in different files that collide on a lookup key must agree.

        When cross-file duplicates exist, exact lookups are unaffected, but
        for any other casing the winner in `_build_lookup_index()` depends
        on filesystem glob order. That is harmless while the entries agree
        on functional metadata; this test fails if they ever drift.
        sync_models.py excludes curated models from the generated
        together.yml (see tests/model/test_sync_models.py), so this test now
        mainly backstops collisions between curated files. Display-only
        fields (display_name, organization) may differ. Same-file collisions
        are excluded: they resolve deterministically by insertion order, and
        the recurring `latest` version key shadows earlier models by design.
        """
        from pathlib import Path

        from inspect_ai.model._model_data import model_data
        from inspect_ai.model._model_data.model_data import (
            create_model_info,
            load_organizations_from_yaml,
            model_key,
        )
        from inspect_ai.model._model_info import _normalize_for_lookup

        functional_fields = (
            "context_length",
            "output_tokens",
            "reasoning",
            "reasoning_effort_default",
            "knowledge_cutoff_date",
            "release_date",
            "family",
        )

        data_dir = Path(model_data.__file__).parent
        entries: dict[str, list[tuple[str, str, ModelInfo]]] = {}
        for info_file in sorted(data_dir.glob("*.yml")):
            for org, org_data in load_organizations_from_yaml(info_file).items():
                for model_name, model_def in org_data.models.items():
                    names = [model_name, *(model_def.aliases or [])]
                    infos = [create_model_info(org_data.display_name, model_def)] * len(
                        names
                    )
                    for version_name, version_data in (
                        model_def.versions or {}
                    ).items():
                        version_info = create_model_info(
                            org_data.display_name, model_def, version_data
                        )
                        for name in [version_name, *(version_data.aliases or [])]:
                            names.append(name)
                            infos.append(version_info)
                    for name, info in zip(names, infos):
                        key = model_key(org, name)
                        entries.setdefault(_normalize_for_lookup(key), []).append(
                            (info_file.name, key, info)
                        )

        for normalized, group in entries.items():
            for i, (first_file, first_key, first_info) in enumerate(group):
                for other_file, other_key, other_info in group[i + 1 :]:
                    if other_file == first_file:
                        continue
                    for field in functional_fields:
                        first_value = getattr(first_info, field)
                        other_value = getattr(other_info, field)
                        if first_value is None or other_value is None:
                            continue
                        assert first_value == other_value, (
                            f"Model data entries colliding on lookup key "
                            f"'{normalized}' disagree on {field}: "
                            f"{first_file}:{first_key} has {first_value!r} but "
                            f"{other_file}:{other_key} has {other_value!r}"
                        )

    def test_same_display_name_entries_agree_within_a_file(self) -> None:
        """One model keyed several ways in a file must not drift between keys.

        A model served by several providers gets an entry per provider naming
        scheme (zai.yml keys GLM 5.3 as zai-org/glm-5.3, fireworks/glm-5p3 and
        z-ai/glm-5.3). Those keys never collide, so
        `test_colliding_lookup_keys_agree_across_files` cannot see them; the
        shared display name is what identifies them as the same model. YAML
        anchors keep them in sync today, and this fails if a future edit
        expands one copy and updates only it.
        """
        from pathlib import Path

        from inspect_ai.model._model_data import model_data, sync_models
        from inspect_ai.model._model_data.model_data import (
            create_model_info,
            load_organizations_from_yaml,
        )

        functional_fields = (
            "context_length",
            "output_tokens",
            "reasoning",
            "reasoning_effort_default",
            "knowledge_cutoff_date",
            "release_date",
            "family",
        )

        data_dir = Path(model_data.__file__).parent
        for info_file in sorted(data_dir.glob("*.yml")):
            if info_file.name in sync_models.GENERATED_FILES:
                continue
            by_display_name: dict[str, list[tuple[str, ModelInfo]]] = {}
            for org, org_data in load_organizations_from_yaml(info_file).items():
                for model_name, model_def in org_data.models.items():
                    if not model_def.display_name:
                        continue
                    by_display_name.setdefault(model_def.display_name, []).append(
                        (
                            f"{org}/{model_name}",
                            create_model_info(org_data.display_name, model_def),
                        )
                    )
            for display_name, group in by_display_name.items():
                first_key, first_info = group[0]
                for other_key, other_info in group[1:]:
                    for field in functional_fields:
                        first_value = getattr(first_info, field)
                        other_value = getattr(other_info, field)
                        if first_value is None or other_value is None:
                            continue
                        assert first_value == other_value, (
                            f"{info_file.name}: entries sharing display name "
                            f"{display_name!r} disagree on {field}: "
                            f"{first_key} has {first_value!r} but "
                            f"{other_key} has {other_value!r}"
                        )


class TestMultiProviderCuratedModels:
    """One model reached through several providers must bind the same data.

    Each provider derives the organization differently in `canonical_name()`,
    so a single model has several unrelated lookup keys and nothing links
    them. A provider missing from a curated file does not error — it silently
    resolves to a bare synced entry (no release date, no reasoning) or, if the
    provider's org appears in no data file at all, to None. Both were live
    defects before zai.yml covered all three routes.

    Add a row when curating a model that more than one provider serves.
    """

    # (label, [lookup key per provider naming scheme])
    MULTI_PROVIDER_KEYS = [
        ("GLM 5.3", ["zai-org/GLM-5.3", "fireworks/glm-5p3", "z-ai/glm-5.3"]),
        (
            "GLM 5.3 Flash",
            [
                "zai-org/GLM-5.3-Flash",
                "fireworks/glm-5p3-flash",
                "z-ai/glm-5.3-flash",
            ],
        ),
        ("GLM 5.2", ["zai-org/GLM-5.2", "fireworks/glm-5p2", "z-ai/glm-5.2"]),
    ]

    @pytest.mark.parametrize(
        "label,keys", MULTI_PROVIDER_KEYS, ids=[row[0] for row in MULTI_PROVIDER_KEYS]
    )
    def test_every_provider_key_shape_binds_the_same_metadata(
        self, label: str, keys: list[str]
    ) -> None:
        infos = {key: get_model_info(key) for key in keys}

        unresolved = sorted(key for key, info in infos.items() if info is None)
        assert unresolved == [], (
            f"{label}: no model info for {unresolved}. Curate these keys in the "
            f"creator's data file so every provider route resolves."
        )

        resolved = {key: info for key, info in infos.items() if info is not None}

        # Deliberately not asserting literal values: the point is that the
        # routes agree, so refreshing the data does not churn this test.
        for field in ("context_length", "output_tokens", "reasoning"):
            values = {key: getattr(info, field) for key, info in resolved.items()}
            assert len(set(values.values())) == 1, (
                f"{label}: provider routes disagree on {field}: {values}"
            )

        # The reason these entries are curated at all: provider catalogs report
        # a context length and nothing else.
        undated = sorted(
            key for key, info in resolved.items() if info.release_date is None
        )
        assert undated == [], f"{label}: release date missing for {undated}"

    def test_bare_glm_name_resolves_to_the_creator_not_the_host(self) -> None:
        """`fireworks` is in PROVIDER_SCOPED_ORGS, so it must lose a bare match.

        Mirrors the kimi-k3 case above: "fireworks" is a shorter org string
        than "zai-org", so without the fuzzy-match exclusion the host entry
        would outscore the curated creator entry.
        """
        info = get_model_info("glm-5.3")
        assert info is not None
        assert info.organization == "Z.ai"
        assert info.release_date is not None


class TestProviderScopedOrgs:
    """Provider-scoped catalogs are exact-match only.

    `fireworks.yml` is keyed by the hosting provider rather than the model
    creator, so its entries are authoritative for a `fireworks/...` lookup but
    must never win a fuzzy match against another provider's bare model name.
    """

    def test_exact_lookup_uses_the_fireworks_catalog(self):
        info = get_model_info("fireworks/deepseek-r1-0528")
        assert info is not None
        assert info.context_length == 163840

    def test_case_insensitive_lookup_still_reaches_the_catalog(self):
        info = get_model_info("fireworks/DeepSeek-R1-0528")
        assert info is not None
        assert info.context_length == 163840

    def test_bare_name_does_not_fuzzy_match_a_fireworks_entry(self):
        """A bare `kimi-k3` (e.g. from Groq) keeps resolving to Moonshot AI.

        "fireworks" is shorter than "moonshotai", so without the exclusion it
        would outscore the curated entry.
        """
        info = get_model_info("kimi-k3")
        assert info is not None
        assert info.organization == "Moonshot AI"

    def test_bare_name_resolution_is_unchanged_for_shadowed_models(self):
        """Adding fireworks/deepseek-r1-0528 must not alter the bare lookup."""
        info = get_model_info("deepseek-r1-0528")
        assert info is not None
        assert info.organization == "DeepSeek"


class TestGetModelInputTokens:
    """Tests for get_model_input_tokens function."""

    def test_claude_sonnet_4_6(self):
        """Test that Claude Sonnet 4.6 reports 1MM input tokens."""
        model = get_model("anthropic/claude-sonnet-4-6")
        tokens = get_model_input_tokens(model)
        assert tokens == 1_000_000

    def test_claude_opus_4_6(self):
        """Test that Claude Opus 4.6 reports 1MM input tokens."""
        model = get_model("anthropic/claude-opus-4-6")
        tokens = get_model_input_tokens(model)
        assert tokens == 1_000_000

    def test_claude_opus_5(self):
        """Test that Claude Opus 5 reports 1MM input tokens."""
        model = get_model("anthropic/claude-opus-5")
        tokens = get_model_input_tokens(model)
        assert tokens == 1_000_000

    def test_claude_opus_5_5(self):
        """Test that Claude Opus 5.5 reports 1MM input tokens."""
        model = get_model("anthropic/claude-opus-5-5")
        tokens = get_model_input_tokens(model)
        assert tokens == 1_000_000
        # distinguishes the explicit entry from a fuzzy match of opus-5
        info = get_model_info("anthropic/claude-opus-5-5")
        assert info is not None
        assert info.snapshot == "20260922"
        assert str(info.release_date) == "2026-09-22"
        assert str(info.knowledge_cutoff_date) == "2026-06-01"
        assert info.reasoning_effort_default == "medium"
        # the Bedrock id resolves to the same entry via its alias
        bedrock_info = get_model_info("bedrock/anthropic.claude-opus-5-5")
        assert bedrock_info is not None
        assert bedrock_info.snapshot == "20260922"

    def test_claude_sonnet_5_5(self):
        """Test that Claude Sonnet 5.5 reports 1MM input tokens."""
        model = get_model("anthropic/claude-sonnet-5-5")
        tokens = get_model_input_tokens(model)
        assert tokens == 1_000_000
        # distinguishes the explicit entry from a fuzzy match of sonnet-5
        info = get_model_info("anthropic/claude-sonnet-5-5")
        assert info is not None
        assert info.snapshot == "20260928"
        assert str(info.release_date) == "2026-09-28"
        assert str(info.knowledge_cutoff_date) == "2026-06-01"
        assert info.output_tokens == 128_000
        assert info.reasoning_effort_default == "high"
        # the Bedrock id resolves to the same entry via its alias
        bedrock_info = get_model_info("bedrock/anthropic.claude-sonnet-5-5")
        assert bedrock_info is not None
        assert bedrock_info.snapshot == "20260928"

    def test_claude_opus_5_6(self):
        """Test that Claude Opus 5.6 reports 1MM input tokens."""
        model = get_model("anthropic/claude-opus-5-6")
        tokens = get_model_input_tokens(model)
        assert tokens == 1_000_000
        # distinguishes the explicit entry from a fuzzy match of opus-5-5
        info = get_model_info("anthropic/claude-opus-5-6")
        assert info is not None
        assert info.snapshot == "20261221"
        assert str(info.release_date) == "2026-12-21"
        assert str(info.knowledge_cutoff_date) == "2026-10-01"
        assert info.output_tokens == 128_000
        assert info.reasoning_effort_default == "medium"
        # the Bedrock id resolves to the same entry via its alias
        bedrock_info = get_model_info("bedrock/anthropic.claude-opus-5-6")
        assert bedrock_info is not None
        assert bedrock_info.snapshot == "20261221"

    def test_claude_sonnet_5_6(self):
        """Test that Claude Sonnet 5.6 reports 1MM input tokens."""
        model = get_model("anthropic/claude-sonnet-5-6")
        tokens = get_model_input_tokens(model)
        assert tokens == 1_000_000
        # distinguishes the explicit entry from a fuzzy match of sonnet-5-5
        info = get_model_info("anthropic/claude-sonnet-5-6")
        assert info is not None
        assert info.snapshot == "20261221"
        assert str(info.release_date) == "2026-12-21"
        assert str(info.knowledge_cutoff_date) == "2026-10-01"
        assert info.output_tokens == 128_000
        # unlike Sonnet 5.5, whose default is `high`
        assert info.reasoning_effort_default == "medium"
        # the Bedrock id resolves to the same entry via its alias
        bedrock_info = get_model_info("bedrock/anthropic.claude-sonnet-5-6")
        assert bedrock_info is not None
        assert bedrock_info.snapshot == "20261221"

    def test_claude_haiku_5_5(self):
        """Test that Claude Haiku 5.5 reports 1MM input tokens."""
        model = get_model("anthropic/claude-haiku-5-5")
        tokens = get_model_input_tokens(model)
        assert tokens == 1_000_000
        # distinguishes the explicit entry from a fuzzy match of haiku-4-5
        info = get_model_info("anthropic/claude-haiku-5-5")
        assert info is not None
        assert info.snapshot == "20261007"
        assert str(info.release_date) == "2026-10-07"
        assert str(info.knowledge_cutoff_date) == "2026-06-01"
        assert info.output_tokens == 128_000
        assert info.reasoning_effort_default == "medium"
        # the Bedrock id resolves to the same entry via its alias
        bedrock_info = get_model_info("bedrock/anthropic.claude-haiku-5-5")
        assert bedrock_info is not None
        assert bedrock_info.snapshot == "20261007"

    def test_claude_fable_5(self):
        """Test that Claude Fable 5 reports 1MM input tokens."""
        model = get_model("anthropic/claude-fable-5")
        tokens = get_model_input_tokens(model)
        assert tokens == 1_000_000

    def test_claude_mythos_5(self):
        """Test that Claude Mythos 5 reports 1MM input tokens."""
        model = get_model("anthropic/claude-mythos-5")
        tokens = get_model_input_tokens(model)
        assert tokens == 1_000_000

    def test_claude_fable_5_1(self):
        """Test that Claude Fable 5.1 reports 1MM input tokens."""
        model = get_model("anthropic/claude-fable-5-1")
        tokens = get_model_input_tokens(model)
        assert tokens == 1_000_000
        # the snapshot and cutoff prove the explicit 5.1 registration resolved
        # (a fuzzy match of the fable-5 base entry would report the same input
        # tokens but carry the base snapshot and its older cutoff)
        info = get_model_info("anthropic/claude-fable-5-1")
        assert info is not None
        assert info.snapshot == "20260901"
        assert str(info.knowledge_cutoff_date) == "2026-06-01"

    def test_claude_mythos_5_1(self):
        """Test that Claude Mythos 5.1 reports 1MM input tokens."""
        model = get_model("anthropic/claude-mythos-5-1")
        tokens = get_model_input_tokens(model)
        assert tokens == 1_000_000
        info = get_model_info("anthropic/claude-mythos-5-1")
        assert info is not None
        assert info.snapshot == "20260901"
        assert str(info.knowledge_cutoff_date) == "2026-06-01"

    def test_claude_fable_5_2(self):
        """Test that Claude Fable 5.2 resolves to its own registration."""
        model = get_model("anthropic/claude-fable-5-2")
        tokens = get_model_input_tokens(model)
        assert tokens == 1_000_000
        info = get_model_info("anthropic/claude-fable-5-2")
        assert info is not None
        assert info.model == "Claude Fable 5.2"
        assert info.snapshot == "20261109"
        assert str(info.knowledge_cutoff_date) == "2026-06-01"
        assert info.reasoning_effort_default == "high"

    def test_claude_mythos_5_2(self):
        """Test that Claude Mythos 5.2 resolves to its own registration."""
        model = get_model("anthropic/claude-mythos-5-2")
        tokens = get_model_input_tokens(model)
        assert tokens == 1_000_000
        info = get_model_info("anthropic/claude-mythos-5-2")
        assert info is not None
        # not a fuzzy match onto Mythos 5 (snapshot 20260609, cutoff 2026-01-01)
        assert info.model == "Claude Mythos 5.2"
        assert info.snapshot == "20261109"
        assert str(info.knowledge_cutoff_date) == "2026-06-01"
        assert info.reasoning_effort_default == "high"
        bedrock_info = get_model_info("anthropic/bedrock/anthropic.claude-mythos-5-2")
        assert bedrock_info is not None
        assert bedrock_info.model == "Claude Mythos 5.2"

    def test_claude_mythos_preview(self):
        """Test that Claude Mythos Preview reports 1MM input tokens."""
        model = get_model("anthropic/claude-mythos-preview")
        tokens = get_model_input_tokens(model)
        assert tokens == 1_000_000
        info = get_model_info("anthropic/claude-mythos-preview")
        assert info is not None
        assert info.model == "Claude Mythos Preview"
        # the preview is a distinct entry, not a fuzzy match onto mythos-5
        # (which would report a 2026-06-09 release and a `high` effort default)
        assert str(info.release_date) == "2026-04-07"
        # deliberately unset rather than guessed (see anthropic.yml)
        assert info.knowledge_cutoff_date is None
        assert info.reasoning_effort_default is None

    @pytest.mark.parametrize(
        "model_name,release_date",
        [("gemini-3.8-flash", "2026-09-02"), ("gemini-3.7-flash", "2026-08-13")],
    )
    def test_gemini_3_7_plus_flash(self, model_name: str, release_date: str) -> None:
        """Gemini 3.7/3.8 Flash resolve to their own entries (1M context)."""
        model = get_model(f"google/{model_name}", api_key="test-key")
        assert get_model_input_tokens(model) == 1_048_576
        info = get_model_info(f"google/{model_name}")
        assert info is not None
        assert str(info.release_date) == release_date
        assert str(info.knowledge_cutoff_date) == "2026-03-01"
        assert info.reasoning_effort_default == "medium"

    def test_gemini_4_argon(self) -> None:
        """Gemini 4 Argon resolves to its own entry (1M context, 64K output)."""
        model = get_model("google/gemini-4-argon", api_key="test-key")
        assert get_model_input_tokens(model) == 1_048_576
        info = get_model_info("google/gemini-4-argon")
        assert info is not None
        assert info.model == "Gemini 4 Argon"
        assert str(info.release_date) == "2026-10-13"
        assert str(info.knowledge_cutoff_date) == "2026-03-01"
        assert info.output_tokens == 65_536
        assert info.reasoning is True
        assert info.reasoning_effort_default == "medium"

    def test_gemini_4_carbon(self) -> None:
        """Gemini 4 Carbon resolves to its own entry (1M context, 64K output)."""
        model = get_model("google/gemini-4-carbon", api_key="test-key")
        assert get_model_input_tokens(model) == 1_048_576
        info = get_model_info("google/gemini-4-carbon")
        assert info is not None
        assert info.model == "Gemini 4 Carbon"
        assert str(info.release_date) == "2026-11-10"
        assert str(info.knowledge_cutoff_date) == "2026-03-01"
        assert info.output_tokens == 65_536
        assert info.reasoning is True
        assert info.reasoning_effort_default == "medium"

    def test_gemini_4_hydrogen(self) -> None:
        """Gemini 4 Hydrogen resolves to its own entry (1M context, 64K output)."""
        model = get_model("google/gemini-4-hydrogen", api_key="test-key")
        assert get_model_input_tokens(model) == 1_048_576
        info = get_model_info("google/gemini-4-hydrogen")
        assert info is not None
        assert info.model == "Gemini 4 Hydrogen"
        assert str(info.release_date) == "2026-11-12"
        assert str(info.knowledge_cutoff_date) == "2026-03-01"
        assert info.output_tokens == 65_536
        assert info.reasoning is True
        assert info.reasoning_effort_default == "high"

    def test_gemini_4_neon(self) -> None:
        """Gemini 4 Neon resolves to its own entry (1M context, 64K output)."""
        model = get_model("google/gemini-4-neon", api_key="test-key")
        assert get_model_input_tokens(model) == 1_048_576
        info = get_model_info("google/gemini-4-neon")
        assert info is not None
        assert info.model == "Gemini 4 Neon"
        assert str(info.release_date) == "2026-11-18"
        assert str(info.knowledge_cutoff_date) == "2026-03-01"
        assert info.output_tokens == 65_536
        assert info.reasoning is True
        assert info.reasoning_effort_default == "high"

    def test_gemini_helium(self) -> None:
        """Gemini Helium resolves to its own entry (1M context, 64K output)."""
        model = get_model("google/gemini-helium", api_key="test-key")
        assert get_model_input_tokens(model) == 1_048_576
        info = get_model_info("google/gemini-helium")
        assert info is not None
        assert info.model == "Gemini Helium"
        assert str(info.release_date) == "2026-12-18"
        assert str(info.knowledge_cutoff_date) == "2026-03-01"
        assert info.output_tokens == 65_536
        assert info.reasoning is True
        assert info.reasoning_effort_default == "high"

    def test_claude_latest_defaults_to_1m(self):
        """An unknown/future Claude model assumes the 1M frontier."""
        # A hypothetical future model name, which the capability table doesn't list
        model = get_model("anthropic/claude-sonnet-4-9")
        tokens = get_model_input_tokens(model)
        assert tokens == 1_000_000

    @pytest.mark.parametrize(
        "model_name,expected",
        [
            ("claude-opus-4.8", 1_000_000),
            ("claude-sonnet-4.6", 1_000_000),
            ("claude-sonnet-4.5", 200_000),
            ("claude-4-sonnet-20250514", 200_000),
            ("claude-3.7-sonnet", 200_000),
        ],
    )
    def test_dotted_and_version_first_claude_names_have_their_window(
        self, model_name: str, expected: int
    ) -> None:
        """A gateway spelling of a release has that release's context window."""
        model = get_model(f"anthropic/{model_name}")
        assert get_model_input_tokens(model) == expected

    def test_unregistered_claude_5_defaults_to_1m(self):
        """Unregistered Claude 5 variants assume the 1M frontier.

        Claude 5 detection matches any ``claude-*-5``, so a tier-named
        ``claude-opus-5-0`` or a new codename ``claude-saga-5`` is classified as
        Claude 5 even though it is not in the database. The
        input_tokens_name() fallback must still resolve such names to 1M rather
        than missing the database lookup entirely.
        """
        for model_name in (
            "anthropic/claude-opus-5-0",
            "anthropic/claude-sonnet-5-0",
            "anthropic/claude-saga-5",
        ):
            model = get_model(model_name)
            tokens = get_model_input_tokens(model)
            assert tokens == 1_000_000, model_name

    def test_claude_latest_with_1m_beta(self):
        """Test that a future Claude model with 1M beta maps to opus-4-6 (1MM)."""
        model = get_model(
            "anthropic/claude-sonnet-4-9",
            betas=["context-1m-2025-08-07"],
        )
        tokens = get_model_input_tokens(model)
        assert tokens == 1_000_000

    def test_openai_codename_maps_to_gpt_5_6(self):
        """An OpenAI codename (is_latest) aliases to gpt-5.6's input tokens."""
        model = get_model("openai/foo-bar-22", api_key="test-key")
        tokens = get_model_input_tokens(model)
        assert tokens == 922_000

    def test_openai_known_model_unaffected(self):
        """A known OpenAI model still reports its own input tokens."""
        model = get_model("openai/gpt-4o", api_key="test-key")
        tokens = get_model_input_tokens(model)
        assert tokens == get_model_info("openai/gpt-4o").input_tokens

    def test_explicit_set_model_info_overrides_codename_alias(self):
        """An explicit set_model_info() wins over the frontier aliasing.

        A codename normally aliases to gpt-5.6's window; an explicit registration
        means the caller knows the real window and must take precedence.
        """
        model = get_model("openai/foo-bar-22", api_key="test-key")
        assert get_model_input_tokens(model) == 922_000  # aliased by default
        set_model_info("openai/foo-bar-22", ModelInfo(context_length=4242))
        assert get_model_input_tokens(model) == 4242

    def test_codename_override_does_not_affect_frontier_model(self):
        """Overriding a codename must not leak into the real frontier model."""
        set_model_info("openai/foo-bar-22", ModelInfo(context_length=4242))
        frontier = get_model("openai/gpt-5.6", api_key="test-key")
        tokens = get_model_input_tokens(frontier)
        assert tokens is not None
        assert tokens != 4242


class TestGetModelInputBudget:
    """Tests for get_model_input_budget function."""

    def test_window_minus_reserve_for_a_known_model(self):
        set_model_info("mockllm/model", ModelInfo(context_length=200_000))
        model = get_model("mockllm/model")
        # mockllm has no provider max_tokens default, so the reserve is
        # inspect_ai's own default output reserve (4096)
        assert get_model_input_budget(model) == 200_000 - 4096

    def test_config_max_tokens_changes_the_reserve(self):
        set_model_info("mockllm/model", ModelInfo(context_length=200_000))
        model = get_model("mockllm/model")
        assert (
            get_model_input_budget(model, GenerateConfig(max_tokens=1000))
            == 200_000 - 1000
        )

    def test_reserve_is_capped_at_half_the_window(self):
        set_model_info("mockllm/model", ModelInfo(context_length=200_000))
        model = get_model("mockllm/model")
        assert (
            get_model_input_budget(model, GenerateConfig(max_tokens=500_000))
            == 200_000 // 2
        )

    def test_active_model_generate_config_follows_into_the_reserve(self):
        """The reserve follows the active generate config, as generate does.

        The monitor role falls back to active_model() and the eval's
        --max-tokens reaches generate through _resolve_config, so the budget
        must reserve that max_tokens even when no config is passed here.
        """
        from inspect_ai.model._generate_config import (
            active_generate_config_context_var,
        )
        from inspect_ai.model._model import (
            active_model_context_var,
            init_active_model,
        )

        set_model_info("mockllm/model", ModelInfo(context_length=200_000))
        model = get_model("mockllm/model")
        model_token = active_model_context_var.set(active_model_context_var.get(None))
        config_token = active_generate_config_context_var.set(
            active_generate_config_context_var.get()
        )
        try:
            init_active_model(model, GenerateConfig(max_tokens=20_000))
            assert get_model_input_budget(model) == 200_000 - 20_000
        finally:
            active_model_context_var.reset(model_token)
            active_generate_config_context_var.reset(config_token)

    def test_unknown_window_falls_back_to_default_and_warns_once(
        self, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ):
        import inspect_ai._util.logger as logger_module

        monkeypatch.setattr(logger_module, "_warned", [])
        model = get_model("noload/unknown-window")
        assert get_model_input_tokens(model) is None
        with caplog.at_level("WARNING"):
            first = get_model_input_budget(model, GenerateConfig(max_tokens=4096))
            second = get_model_input_budget(model, GenerateConfig(max_tokens=4096))
        assert first == second == DEFAULT_CONTEXT_WINDOW - 4096
        warnings = [
            r.getMessage()
            for r in caplog.records
            if "Unable to determine context window" in r.getMessage()
        ]
        assert len(warnings) == 1


class TestResultCaching:
    """Tests for the result-level memoization in get_model_info."""

    def test_failed_lookup_only_runs_fuzzy_match_once(self, monkeypatch):
        """A second lookup of an unknown model must not re-run fuzzy matching."""
        from inspect_ai.model import _model_info as model_info_module

        call_count = 0
        original_fuzzy = model_info_module._fuzzy_match

        def counting_fuzzy(name, db):
            nonlocal call_count
            call_count += 1
            return original_fuzzy(name, db)

        monkeypatch.setattr(model_info_module, "_fuzzy_match", counting_fuzzy)

        # First call: cache miss, fuzzy runs.
        result1 = get_model_info("unknown-provider/never-heard-of-it-xyz")
        assert result1 is None
        assert call_count == 1

        # Second call: cache hit, fuzzy must not run again.
        result2 = get_model_info("unknown-provider/never-heard-of-it-xyz")
        assert result2 is None
        assert call_count == 1

    def test_successful_lookup_is_cached(self, monkeypatch):
        """A second lookup of a known model must not re-run any matching."""
        from inspect_ai.model import _model_info as model_info_module

        # Prime the cache.
        first = get_model_info("anthropic/claude-sonnet-4")
        assert first is not None

        lookup_calls = 0
        original_lookup = model_info_module._lookup_in_db

        def counting_lookup(name, db):
            nonlocal lookup_calls
            lookup_calls += 1
            return original_lookup(name, db)

        monkeypatch.setattr(model_info_module, "_lookup_in_db", counting_lookup)

        second = get_model_info("anthropic/claude-sonnet-4")
        assert second is first
        assert lookup_calls == 0

    def test_set_model_info_invalidates_cache(self):
        """set_model_info() must make subsequent lookups see the new info."""
        # Cache a None result for a name we'll subsequently register.
        before = get_model_info("test-org/cache-invalidation-model")
        assert before is None

        # Register custom info under that exact name.
        set_model_info(
            "test-org/cache-invalidation-model",
            ModelInfo(context_length=12345),
        )

        # The cached None must have been invalidated.
        after = get_model_info("test-org/cache-invalidation-model")
        assert after is not None
        assert after.context_length == 12345

    def test_set_model_cost_invalidates_cache(self):
        """set_model_cost() must make subsequent lookups see the new cost."""
        # Prime the cache with a known model.
        first = get_model_info("anthropic/claude-sonnet-4")
        assert first is not None

        set_model_cost(
            "anthropic/claude-sonnet-4",
            ModelCost(
                input=1.0, output=2.0, input_cache_write=0.5, input_cache_read=0.1
            ),
        )

        after = get_model_info("anthropic/claude-sonnet-4")
        assert after is not None
        assert after.cost is not None
        assert after.cost.input == 1.0
        assert after.cost.output == 2.0


class TestDoesNotReinstantiateProvider:
    """Lookups for an already-instantiated model must never re-resolve a provider.

    Re-resolving instantiates the provider a second time, which for local
    providers (e.g. HuggingFace) reloads the model weights into GPU memory and
    can OOM-crash the run. These guard the per-generation / startup hot paths.
    """

    @staticmethod
    def _track_get_model(monkeypatch: Any) -> list[Any]:
        """Patch get_model to record calls. Returns the call-args list.

        Counting (rather than raising) is required because the provider-resolving
        fallback in _resolve_model_info swallows exceptions via a broad
        ``except (ValueError, Exception)`` -- a raised AssertionError would be
        caught and the unwanted instantiation would go undetected.
        """
        calls: list[Any] = []

        def tracking_get_model(*args: Any, **kwargs: Any) -> None:
            calls.append((args, kwargs))
            raise RuntimeError("provider resolution should not happen")

        monkeypatch.setattr("inspect_ai.model._model.get_model", tracking_get_model)
        return calls

    def test_record_usage_does_not_instantiate_provider(self, monkeypatch):
        """Recording usage for a local model must not re-resolve (reload) it."""
        from inspect_ai.model._model import record_and_check_model_usage
        from inspect_ai.model._model_output import ModelUsage

        # create the model first
        model = get_model("noload/totally-unknown-model-xyz")

        calls = self._track_get_model(monkeypatch)

        record_and_check_model_usage(
            model,
            ModelUsage(input_tokens=1, output_tokens=1, total_tokens=2),
        )
        assert calls == []

    def test_get_model_input_tokens_does_not_instantiate_provider(self, monkeypatch):
        """Compaction's context-window lookup must not re-resolve the model."""
        # create the model first (via the registered no-load provider) so the
        # patch below only affects the get_model_input_tokens() call path
        model = get_model("noload/totally-unknown-model-xyz")

        calls = self._track_get_model(monkeypatch)

        assert get_model_input_tokens(model) is None
        assert calls == []

    def test_direct_lookup_still_returns_configured_cost(self):
        """The fix must not drop cost data for the usage-recording path.

        Built-in models ship no cost; cost comes from set_model_cost() /
        --model-cost-config. record_and_check_model_usage() now uses the direct
        lookup, so configured costs must still be visible through it.
        """
        set_model_cost(
            "anthropic/claude-sonnet-4",
            ModelCost(
                input=1.0, output=2.0, input_cache_write=0.5, input_cache_read=0.1
            ),
        )
        info = _get_model_info_direct("anthropic/claude-sonnet-4")
        assert info is not None
        assert info.cost is not None
        assert info.cost.input == 1.0

    def test_direct_lookup_finds_cost_keyed_by_full_model_string(self):
        """Cost keyed under the user-facing string must be found for a Model.

        Routed providers (together, hf-inference-providers, custom routed
        providers) strip a route prefix in canonical_name(), so it differs from
        the user-facing string that set_model_info/set_model_cost key under.
        mockllm reproduces the mismatch: str(model) is "mockllm/model" but
        canonical_name() is "model". A canonical-only lookup drops the cost.
        """
        from inspect_ai.model._model import record_and_check_model_usage
        from inspect_ai.model._model_output import ModelUsage

        set_model_info(
            "mockllm/model",
            ModelInfo(
                cost=ModelCost(
                    input=1000.0,
                    output=1000.0,
                    input_cache_write=0.0,
                    input_cache_read=0.0,
                )
            ),
        )
        model = get_model("mockllm/model")
        assert str(model) == "mockllm/model"
        assert model.canonical_name() == "model"

        info = _get_model_info_direct(model)
        assert info is not None
        assert info.cost is not None
        assert info.cost.input == 1000.0

        usage = ModelUsage(input_tokens=3, output_tokens=4, total_tokens=7)
        record_and_check_model_usage(model, usage)
        # (3 * 1000 + 4 * 1000) / 1_000_000 = 0.007
        assert usage.total_cost == pytest.approx(0.007)


def test_bundled_model_data_yaml_io_has_explicit_encoding() -> None:
    """Bundled model-data YAML must be read and written with an explicit encoding.

    The YAML ships inside the package and is UTF-8, but a plain `open()`
    decodes with the platform locale: on Windows with a CJK ANSI code page
    (cp932/936/949/950) every model call died on the em dash in `zai.yml`
    (#5433). CI cannot observe this — ubuntu coerces non-UTF-8 locales to
    UTF-8 (PEP 538/540) — so the guard is a source scan, mirroring
    `tests/_control/test_ctl.py::test_no_bare_click_exit_in_ctl_error_sites`.
    """
    import inspect_ai.model._model_data as model_data_package

    package_dir = Path(model_data_package.__file__).parent
    offenders = [
        f"{path.name}:{lineno}"
        for path in sorted(package_dir.glob("*.py"))
        for lineno, line in enumerate(
            path.read_text(encoding="utf-8").splitlines(), start=1
        )
        if re.search(r"(?<![\w.])open\(", line)
        and "encoding=" not in line
        and not re.search(r"[\"'](rb|br|wb|bw)[\"']", line)
    ]
    assert not offenders, (
        "open() without an explicit encoding in _model_data/ — bundled YAML "
        f"is UTF-8 and must be read as such (#5433): {offenders}"
    )


@modelapi("servedtest")
def servedtest() -> type[ModelAPI]:
    """A provider that reports the models in `output.metadata["served"]`."""
    # an extension implements the hook from the public API
    from inspect_ai.model import ModelOutput, ModelUsage, ServedModelUsage

    class ServedModelAPI(ModelAPI):
        async def generate(self, *args: Any, **kwargs: Any) -> Any:
            raise NotImplementedError

        def served_model_usage(
            self, output: ModelOutput
        ) -> list[ServedModelUsage] | None:
            served = (output.metadata or {}).get("served")
            if served is None:
                return None
            return [ServedModelUsage(m, ModelUsage(**usage)) for m, usage in served]

    return ServedModelAPI


class TestServedModelPricing:
    """Usage is priced by the model that served the call."""

    @staticmethod
    def _cost(rate: float) -> ModelCost:
        return ModelCost(
            input=rate, output=rate, input_cache_write=rate, input_cache_read=rate
        )

    @staticmethod
    def _usage(input_tokens: int, output_tokens: int) -> dict[str, int]:
        return dict(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=input_tokens + output_tokens,
        )

    def _record(self, served: list[tuple[str, dict[str, int]]] | None) -> Any:
        from inspect_ai.model._model import record_and_check_model_usage
        from inspect_ai.model._model_output import ModelOutput, ModelUsage

        model = get_model("servedtest/called")
        output = ModelOutput(
            model="served",
            usage=ModelUsage(**self._usage(3, 4)),
            metadata={"served": served} if served is not None else None,
        )
        assert output.usage is not None
        record_and_check_model_usage(model, output.usage, output=output)
        return output.usage

    @staticmethod
    def _warnings(monkeypatch: Any) -> list[str]:
        from inspect_ai._util import logger as logger_mod
        from inspect_ai.model import _model as model_mod

        warnings: list[str] = []
        monkeypatch.setattr(logger_mod, "_warned", [])
        monkeypatch.setattr(
            model_mod.logger, "warning", lambda msg: warnings.append(msg)
        )
        return warnings

    def test_priced_by_served_model(self):
        set_model_info("servedtest/called", ModelInfo(cost=self._cost(1000.0)))
        set_model_info("served/other", ModelInfo(cost=self._cost(100.0)))
        usage = self._record([("served/other", self._usage(3, 4))])
        # 7 tokens at $100/M, not at the called model's $1000/M
        assert usage.total_cost == pytest.approx(0.0007)

    def test_each_part_priced_by_its_model(self):
        set_model_info("servedtest/called", ModelInfo(cost=self._cost(1000.0)))
        set_model_info("served/first", ModelInfo(cost=self._cost(10.0)))
        set_model_info("served/second", ModelInfo(cost=self._cost(100.0)))
        usage = self._record(
            [("served/first", self._usage(5, 5)), ("served/second", self._usage(3, 4))]
        )
        # 10 tokens at $10/M + 7 tokens at $100/M
        assert usage.total_cost == pytest.approx(0.0001 + 0.0007)

    def test_not_served_by_another_model(self):
        set_model_info("servedtest/called", ModelInfo(cost=self._cost(1000.0)))
        usage = self._record(None)
        assert usage.total_cost == pytest.approx(0.007)

    def test_unknown_served_cost_uses_called_rates_and_warns(self, monkeypatch):
        warnings = self._warnings(monkeypatch)
        set_model_info("servedtest/called", ModelInfo(cost=self._cost(1000.0)))
        set_model_info("served/first", ModelInfo(cost=self._cost(10.0)))
        usage = self._record(
            [
                ("served/first", self._usage(5, 5)),
                ("served/unpriced", self._usage(3, 4)),
            ]
        )
        # the whole call is priced at the called model's rates (7 tokens)
        assert usage.total_cost == pytest.approx(0.007)
        assert warnings == [
            "No cost data for model 'served/unpriced', which served a request to "
            "'servedtest/called'. Pricing the request at the rates of "
            "'servedtest/called'. It is not in the model database, so use "
            "set_model_info() with a ModelInfo that includes cost to add pricing "
            "for 'served/unpriced'."
        ]

        # warned once
        self._record([("served/unpriced", self._usage(3, 4))])
        assert len(warnings) == 1

        # the advertised fix prices the served model
        with pytest.raises(ValueError, match="not found"):
            set_model_cost("served/unpriced", self._cost(100.0))
        set_model_info("served/unpriced", ModelInfo(cost=self._cost(100.0)))
        usage = self._record([("served/unpriced", self._usage(3, 4))])
        assert usage.total_cost == pytest.approx(0.0007)

    def test_unpriced_database_model_warns_to_set_cost(self, monkeypatch):
        warnings = self._warnings(monkeypatch)
        set_model_info("servedtest/called", ModelInfo(cost=self._cost(1000.0)))
        served = "openai/gpt-4o-mini-2024-07-18"
        usage = self._record([(served, self._usage(3, 4))])
        assert usage.total_cost == pytest.approx(0.007)
        assert warnings == [
            f"No cost data for model '{served}', which served a request to "
            "'servedtest/called'. Pricing the request at the rates of "
            "'servedtest/called'. Use set_model_cost() or --model-cost-config to "
            f"add pricing for '{served}'."
        ]

        # the advertised fix prices the served model
        set_model_cost(served, self._cost(100.0))
        usage = self._record([(served, self._usage(3, 4))])
        assert usage.total_cost == pytest.approx(0.0007)

    def test_unknown_served_cost_without_called_cost_does_not_warn(self, monkeypatch):
        warnings = self._warnings(monkeypatch)
        usage = self._record([("served/unpriced", self._usage(3, 4))])
        assert usage.total_cost is None
        assert warnings == []

    def test_snapshot_of_called_model_uses_called_rates(self, monkeypatch):
        """A served name the database knows as the called model is not unpriced."""
        warnings = self._warnings(monkeypatch)
        gpt_4o = get_model_info("openai/gpt-4o")
        assert gpt_4o is not None
        set_model_info(
            "servedtest/called", gpt_4o.model_copy(update={"cost": self._cost(1000.0)})
        )
        usage = self._record([("openai/gpt-4o-2024-08-06", self._usage(3, 4))])
        assert usage.total_cost == pytest.approx(0.007)
        assert warnings == []

    def _router(self, monkeypatch: Any, served: str, calls: list[str]) -> Model:
        """A router whose calls (7 tokens) `served` serves, driven through `generate()`."""
        from inspect_ai.model._model_output import ModelOutput, ModelUsage

        model = get_model("servedtest/router", memoize=False)

        async def generate(*args: Any, **kwargs: Any) -> ModelOutput:
            calls.append(served)
            output = ModelOutput.from_content(model="served", content="hi")
            output.usage = ModelUsage(**self._usage(3, 4))
            output.metadata = {"served": [(served, self._usage(3, 4))]}
            return output

        monkeypatch.setattr(model.api, "generate", generate)
        return model

    async def test_cost_limit_refuses_a_router_without_its_own_price(
        self, monkeypatch: Any
    ) -> None:
        from inspect_ai.util._limit import UnmeteredCallError, cost_limit

        set_model_info("served/other", ModelInfo(cost=self._cost(100.0)))
        calls: list[str] = []
        router = self._router(monkeypatch, "served/other", calls)

        with cost_limit(1.0):
            with pytest.raises(UnmeteredCallError, match="'servedtest/router'"):
                await router.generate("hi")
        assert calls == []

        # its own price admits it, and its calls are priced from the model
        # that served them
        set_model_info("servedtest/router", ModelInfo(cost=self._cost(1000.0)))
        with cost_limit(1.0) as limit:
            output = await router.generate("hi")
        assert calls == ["served/other"]
        # 7 tokens at $100/M
        assert limit.usage == pytest.approx(0.0007)
        assert output.usage is not None
        assert output.usage.total_cost == pytest.approx(0.0007)

    async def test_router_with_its_own_price_prices_an_unpriced_serving_model(
        self, monkeypatch: Any
    ) -> None:
        from inspect_ai.util._limit import cost_limit

        set_model_info("servedtest/router", ModelInfo(cost=self._cost(1000.0)))
        calls: list[str] = []
        router = self._router(monkeypatch, "served/unpriced", calls)

        with cost_limit(1.0) as limit:
            await router.generate("hi")
        # 7 tokens at the router's $1000/M
        assert limit.usage == pytest.approx(0.007)

    @pytest.mark.parametrize("scope", ["none", "meter", "suspended"])
    async def test_unpriced_router_dispatched_outside_a_cost_limit(
        self, monkeypatch: Any, scope: str
    ) -> None:
        from inspect_ai.util._limit import cost_limit, suspend_cost_limit

        set_model_info("served/other", ModelInfo(cost=self._cost(100.0)))
        calls: list[str] = []
        router = self._router(monkeypatch, "served/other", calls)

        # a meter (no budget) is not a cost limit
        meter = cost_limit(None)
        with meter if scope != "none" else contextlib.nullcontext():
            if scope == "suspended":
                with cost_limit(1.0), suspend_cost_limit():
                    output = await router.generate("hi")
            else:
                output = await router.generate("hi")

        assert calls == ["served/other"]
        # priced from its serving model, as today: 7 tokens at $100/M
        assert output.usage is not None
        assert output.usage.total_cost == pytest.approx(0.0007)
        # the meter records that cost, and nothing while cost is suspended
        assert meter.usage == pytest.approx(0.0007 if scope == "meter" else 0.0)

    def test_cost_limit_sees_served_model_cost(self):
        from inspect_ai.util._limit import LimitExceededError, cost_limit

        set_model_info("servedtest/called", ModelInfo(cost=self._cost(1000.0)))
        set_model_info("served/pricier", ModelInfo(cost=self._cost(2000.0)))
        # the called model's price ($0.007) is under the limit; the served
        # model's ($0.014) is over it
        with cost_limit(0.01):
            with pytest.raises(LimitExceededError) as exc_info:
                self._record([("served/pricier", self._usage(3, 4))])
        assert exc_info.value.value == pytest.approx(0.014)


class TestModelFamilyQualifiedName:
    def test_family_registered_under_full_model_name(self):
        # set_model_info() is keyed by the full provider/model string, but
        # model_name is provider-stripped and canonical_name() drops route
        # prefixes (openai/azure/<deployment>), so model_family() must also
        # look up the qualified name.
        set_model_info(
            "noload/azure/my-deploy", ModelInfo(family="gpt-5.4-mini")
        )
        model = get_model("noload/azure/my-deploy")
        assert model.api.model_family() == "gpt-5.4-mini"
