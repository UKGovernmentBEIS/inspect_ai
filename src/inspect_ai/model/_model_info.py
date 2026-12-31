"""Model information lookup functions.

This module provides functions to look up model metadata (context window,
output tokens, etc.) from a local database, as well as the ability to
register custom model information for models not in the database.
"""

from __future__ import annotations

import re
from logging import getLogger
from typing import TYPE_CHECKING

from inspect_ai.model._model_data.model_data import (
    ModelCost,
    ModelInfo,
    read_model_info,
)

if TYPE_CHECKING:
    from inspect_ai.model._generate_config import GenerateConfig
    from inspect_ai.model._model import Model  # noqa: F401

logger = getLogger(__name__)

# Placeholder api key passed when a provider is instantiated purely to
# canonicalize a model name (see _get_model_info). It exists so that providers
# which require a key can still be constructed, and is not a credential:
# providers must not send it to their underlying SDK.
MODEL_INFO_LOOKUP_API_KEY = "__model_info_lookup__"

# Custom model registry (populated by set_model_info)
_custom_models: dict[str, ModelInfo] = {}
# set_model_cost copies catalog fields, but does not explicitly set a window.
_cost_only_models: set[str] = set()

# Cached model info database
_model_info_cache: dict[str, ModelInfo] | None = None

# Memoized results of model info lookups keyed by input identifier (string name
# or str(Model)) and whether provider resolution is enabled. Includes negative
# results so failed lookups aren't repeated on every turn. Invalidated by
# set_model_info, set_model_cost, and clear_model_info_cache.
_result_cache: dict[tuple[str, bool], ModelInfo | None] = {}


def _get_model_info_db() -> dict[str, ModelInfo]:
    """Get the model info database, loading it on first access."""
    global _model_info_cache
    if _model_info_cache is None:
        _model_info_cache = read_model_info()
    return _model_info_cache


def _normalize_for_lookup(name: str) -> str:
    """Normalize a model name for case-insensitive lookup."""
    return name.lower().replace("_", "-")


def _build_lookup_index() -> dict[str, str]:
    """Build an index mapping normalized names to original keys."""
    db = _get_model_info_db()
    index: dict[str, str] = {}
    for key in db:
        normalized = _normalize_for_lookup(key)
        index[normalized] = key
    return index


# Cached lookup index for case-insensitive matching
_lookup_index: dict[str, str] | None = None


def _get_lookup_index() -> dict[str, str]:
    """Get the lookup index, building it on first access."""
    global _lookup_index
    if _lookup_index is None:
        _lookup_index = _build_lookup_index()
    return _lookup_index


# Known service prefixes that should be stripped for model info lookup.
# These are intermediate routing prefixes (e.g., "azure" in "openai/azure/gpt-4o")
# that indicate a hosting service but don't correspond to the model organization.
# Only stripped when in the "service slot" (middle position of 3-part paths).
SERVICE_PREFIXES = {"azure", "bedrock", "vertex"}

# Hosting providers that serve models from multiple organizations.
# For these providers, we need to detect the organization from the model name.
HOSTING_PROVIDERS = {"azureai", "bedrock", "vertex"}

# Organizations whose database keys name a hosting deployment rather than a
# model creator. Such an entry is authoritative for its own exact key
# ("fireworks/deepseek-r1-0528" is what Fireworks actually serves) but must
# never be a fuzzy candidate for another provider's bare model name: match
# scores fall off with the length of the org prefix, so "fireworks" would
# outscore "moonshotai" for a bare `kimi-k3` query and shadow the curated
# entry. Exact and case-insensitive lookup still reach these keys.
PROVIDER_SCOPED_ORGS = {"fireworks"}


def _detect_org_from_model_name(model_name: str) -> str | None:
    """Detect the organization from a model name pattern.

    Args:
        model_name: The model name (without provider prefix).

    Returns:
        The detected organization, or None if not detected.
    """
    name = model_name.lower()

    # OpenAI models: gpt-*, o1*, o3*, o4*
    if (
        name.startswith("gpt-")
        or name.startswith("o1")
        or name.startswith("o3")
        or name.startswith("o4")
    ):
        return "openai"

    # Anthropic models: claude-*
    if name.startswith("claude"):
        return "anthropic"

    # Mistral models: mistral-*, mixtral-*
    if name.startswith("mistral") or name.startswith("mixtral"):
        return "mistral"

    # Google models: gemini-*
    if name.startswith("gemini"):
        return "google"

    # Moonshot AI models: kimi-*
    if name.startswith("kimi"):
        return "moonshotai"

    # DeepSeek models: deepseek-*
    if name.startswith("deepseek"):
        return "deepseek"

    return None


def _extract_model_name(name: str) -> str:
    """Extract the model name component from a full path.

    For paths like org/model, returns both parts.
    For paths like provider/org/model, returns org/model.
    For paths like provider/service/model where service is a known hosting service
    (azure, bedrock, vertex), strips the service and returns provider/model.
    For hosting providers (azureai, bedrock, vertex), detects the organization
    from the model name.

    Examples:
        "openai/gpt-4o" → "openai/gpt-4o"
        "together/meta-llama/Llama-3" → "meta-llama/Llama-3"
        "openai/azure/gpt-4o" → "openai/gpt-4o" (service prefix stripped)
        "anthropic/bedrock/claude-3" → "anthropic/claude-3" (service prefix stripped)
        "google/vertex/gemini-2" → "google/gemini-2" (service prefix stripped)
        "azureai/gpt-4o" → "openai/gpt-4o" (org detection)
        "azureai/claude-3-sonnet" → "anthropic/claude-3-sonnet" (org detection)
        "bedrock/claude-3-sonnet" → "anthropic/claude-3-sonnet" (org detection)
        "vertex/gemini-2.0-flash" → "google/gemini-2.0-flash" (org detection)
    """
    parts = name.split("/")
    if len(parts) >= 3:
        # Check if the second-to-last part is a known service prefix
        # e.g., "openai/azure/gpt-4o" → parts[-2] is "azure"
        if parts[-2].lower() in SERVICE_PREFIXES:
            # Strip the service prefix: return provider/model
            return f"{parts[-3]}/{parts[-1]}"
    if len(parts) >= 2:
        # Check if this is a hosting provider that needs org detection
        provider = parts[-2].lower()
        if provider in HOSTING_PROVIDERS:
            model_name = parts[-1]
            detected_org = _detect_org_from_model_name(model_name)
            if detected_org:
                return f"{detected_org}/{model_name}"
        return "/".join(parts[-2:])
    return parts[-1] if parts else name


def _normalize_for_fuzzy(name: str) -> str:
    """Aggressive normalization for fuzzy matching.

    Normalizes case, underscores/hyphens, and strips version suffixes.
    """
    name = name.lower()
    name = name.replace("_", "-")
    # Strip version suffixes (-v1, -v2, :0, etc.)
    name = re.sub(r"-v\d+$", "", name)
    name = re.sub(r":\d+$", "", name)
    return name


def _compute_match_score(query: str, target: str) -> int:
    """Compute match score between query and target.

    Returns:
        Score from 0-100. Higher is better.
        - 100: Exact match
        - 50-99: Substring match (scored by overlap ratio)
        - 0: No match
    """
    if query == target:
        return 100  # Exact match

    if query in target or target in query:
        # Substring match - score by overlap ratio
        overlap = len(query) if query in target else len(target)
        max_len = max(len(query), len(target))
        return 50 + int(50 * overlap / max_len)

    return 0


def _fuzzy_match(name: str, db: dict[str, ModelInfo]) -> ModelInfo | None:
    """Try to fuzzy match a model name against the database.

    Extracts the model name component and tries to find the best match
    in the database using normalized comparison.

    Args:
        name: The canonical model name to look up.
        db: The model info database.

    Returns:
        The best matching ModelInfo, or None if no match found.
    """
    model_part = _extract_model_name(name)
    normalized_query = _normalize_for_fuzzy(model_part)

    best_match: tuple[int, str, ModelInfo] | None = None  # (score, key, info)

    for key, info in db.items():
        if key.split("/", 1)[0].lower() in PROVIDER_SCOPED_ORGS:
            continue

        key_model = _extract_model_name(key)
        key_normalized = _normalize_for_fuzzy(key_model)

        score = _compute_match_score(normalized_query, key_normalized)
        if score > 0:
            if best_match is None:
                best_match = (score, key, info)
            elif score > best_match[0]:
                best_match = (score, key, info)

    # Only return matches with reasonable confidence
    if best_match and best_match[0] >= 60:
        return best_match[2]

    return None


def _lookup_in_db(name: str, db: dict[str, ModelInfo]) -> ModelInfo | None:
    """Try to find a model in the database using various matching strategies.

    Args:
        name: The model name to look up.
        db: The model info database.

    Returns:
        ModelInfo if found, None otherwise.
    """
    # Try exact match
    if name in db:
        return db[name]

    # Try case-insensitive match using the lookup index
    index = _get_lookup_index()
    normalized = _normalize_for_lookup(name)
    if normalized in index:
        return db[index[normalized]]

    # Try fuzzy matching
    return _fuzzy_match(name, db)


def _strict_db_key(name: str) -> str | None:
    """The database key for `name` by exact or case-insensitive match.

    Unlike `_lookup_in_db`, there is no fuzzy stage, for callers that try
    several candidate spellings and must not settle on a different model.
    """
    db = _get_model_info_db()
    if name in db:
        return name
    return _get_lookup_index().get(_normalize_for_lookup(name))


def get_model_info(model: str | Model) -> ModelInfo | None:
    """Get model information including context window, output tokens, etc.

    Looks up model information from a local database. Supports standard
    Inspect model strings and performs case-insensitive matching.

    This function first tries direct database lookup, which does not require
    provider SDKs to be installed. It only falls back to full provider
    instantiation if direct lookup fails.

    Pass a Model instance to include a context window discovered from its
    server. String lookups do not identify an endpoint. Closing the provider
    or refreshing credentials invalidates its discovered window.

    Args:
        model: Model name or Model instance. Standard Inspect model strings
            are supported (e.g., "together/meta-llama/Llama-3.1-8B-Instruct").
            The model is resolved and its canonical name is used for lookup.

    Returns:
        ModelInfo object with context_length, output_tokens, organization, etc.
        Returns None if the model is not found in the database.

    Examples:
        ```python
        from inspect_ai.model import get_model_info

        info = get_model_info("together/meta-llama/Llama-3.1-8B-Instruct")
        if info:
            print(f"Context window: {info.context_length}")
        ```
    """
    return _get_model_info(model, resolve_provider=True)


def _get_model_info_direct(model: str | Model) -> ModelInfo | None:
    """Look up model info without instantiating a provider."""
    return _get_model_info(model, resolve_provider=False)


def _get_custom_model_info(model: str) -> ModelInfo | None:
    """Look up model info registered with set_model_info(), if any."""
    return _custom_models.get(model)


def _get_model_info(
    model: str | Model,
    *,
    resolve_provider: bool,
) -> ModelInfo | None:
    # Import here to avoid circular imports
    from inspect_ai.model._model import Model

    identifier = str(model) if isinstance(model, Model) else model
    # An endpoint's limit and a lazy adapter's original name cannot be
    # recovered from the shared name cache.
    if isinstance(model, Model) and (
        model.api._served_context_window is not None
        or model.api.qualified_model_name not in (None, identifier)
    ):
        return _resolve_model_info(model, resolve_provider=resolve_provider)

    cache_key = (identifier, resolve_provider)
    if cache_key in _result_cache:
        return _result_cache[cache_key]

    result = _resolve_model_info(model, resolve_provider=resolve_provider)
    _result_cache[cache_key] = result
    return result


def _resolve_model_info(
    model: str | Model,
    *,
    resolve_provider: bool,
) -> ModelInfo | None:
    # Import here to avoid circular imports
    from inspect_ai.model._model import Model, get_model

    # Get the database
    db = _get_model_info_db()

    if isinstance(model, Model):
        canonical = model.canonical_name()

        # Custom registrations (set_model_info / set_model_cost /
        # --model-cost-config) may be keyed under either the user-facing model
        # string or the canonical name. The two differ for providers that strip a
        # route prefix in canonical_name() (together, hf-inference-providers,
        # custom routed providers), so check both, preferring the more specific
        # full string. The database is keyed by canonical name only.
        window = model.api._served_context_window
        info: ModelInfo | None = None
        for name in (model.api.qualified_model_name, str(model), canonical):
            if name is None or name not in _custom_models:
                continue
            custom = _custom_models[name]
            if info is None:
                info = custom
            if window is None:
                return info
            # A price or family override should not hide a less specific
            # registration that explicitly sets the input budget.
            if custom.input_tokens is not None and name not in _cost_only_models:
                if custom is info:
                    return custom
                fields = info.model_dump()
                fields["context_length"] = custom.context_length
                return ModelInfo(_input_tokens=custom.input_tokens, **fields)

        if info is None:
            info = _lookup_in_db(canonical, db)
        if window is not None:
            # Keep catalog metadata but drop its private input_tokens override.
            fields = info.model_dump() if info else {}
            fields["context_length"] = window
            return ModelInfo(**fields)
        return info

    # For string model names, try direct lookup first (no SDK required)
    # The database includes aliases for common model name formats

    # Check custom registry with original name
    if model in _custom_models:
        return _custom_models[model]

    # Try direct database lookup
    result = _lookup_in_db(model, db)
    if result is not None:
        return result

    if not resolve_provider:
        return None

    # Fall back to full provider instantiation (requires SDK)
    # This handles cases where the model name needs provider-specific canonicalization
    try:
        resolved = get_model(model, api_key=MODEL_INFO_LOOKUP_API_KEY)
        name = resolved.canonical_name()

        if name in _custom_models:
            return _custom_models[name]

        return _lookup_in_db(name, db)
    except (ValueError, Exception):
        # Provider not available or unknown - already tried direct lookup
        return None


def get_model_input_tokens(model: Model) -> int | None:
    from inspect_ai.model._compaction._compaction import DEFAULT_CONTEXT_WINDOW

    # an explicit set_model_info() override for this model takes precedence over the
    # frontier aliasing some providers apply in input_tokens_name() (e.g. an OpenAI
    # pre-deployment codename aliases to the current frontier's context window; an
    # explicit registration means the caller knows the real window). Check the
    # custom registry under both the model string and canonical name, since
    # set_model_info() may be keyed by either.
    if model.api._served_context_window is not None:
        served = _get_model_info_direct(model)
        if served is not None:
            return served.input_tokens

    explicit = (
        _custom_models.get(model.api.qualified_model_name or str(model))
        or _custom_models.get(str(model))
        or _custom_models.get(model.canonical_name())
    )
    if explicit is not None and explicit.input_tokens is not None:
        return explicit.input_tokens

    model_name = model.input_tokens_name()
    # direct (non provider-resolving) lookup: the model is already instantiated,
    # so resolving a provider here would re-instantiate it (reloading local weights)
    model_info = _get_model_info_direct(model_name)
    if model_info:
        return model_info.input_tokens
    elif str(model).startswith("mockllm/"):
        return DEFAULT_CONTEXT_WINDOW
    else:
        return None


def get_model_input_budget(model: Model, config: GenerateConfig | None = None) -> int:
    """Input tokens a generate can use after inspect_ai's output reserve.

    The model's context window (`get_model_input_tokens`) minus the output
    headroom inspect_ai reserves for a `generate` with this `config`. The
    reserve follows the `max_tokens` that `Model.generate` would use, so the
    config is resolved with `model._resolve_config(config)` (which merges the
    active generate config when the model is the active model). When the window
    is unknown, falls back to `DEFAULT_CONTEXT_WINDOW` and warns once for the
    model.
    """
    from inspect_ai._util.logger import warn_once
    from inspect_ai.model._compaction._compaction import DEFAULT_CONTEXT_WINDOW
    from inspect_ai.model._compaction.summary import _output_reserve

    context_window = get_model_input_tokens(model)
    if context_window is None:
        warn_once(
            logger,
            f"Unable to determine context window for {model} (falling back to default of {DEFAULT_CONTEXT_WINDOW})",
        )
        context_window = DEFAULT_CONTEXT_WINDOW
    return context_window - _output_reserve(
        model, context_window, model._resolve_config(config)
    )


def set_model_info(model: str, info: ModelInfo) -> None:
    """Set custom model information for models not in the database.

    Use this to register model information for custom or private models
    that are not included in the built-in database.

    Args:
        model: Model name to register (e.g., "my-provider/custom-model")
        info: ModelInfo object with context_length, output_tokens, etc.

    Examples:
        ```python
        from inspect_ai.model import set_model_info, ModelInfo

        set_model_info(
            "my-provider/custom-model",
            ModelInfo(
                context_length=32000,
                output_tokens=4096,
                organization="My Organization"
            )
        )
        ```
    """
    _cost_only_models.discard(model)
    _custom_models[model] = info
    _result_cache.clear()


def set_model_cost(model: str, cost: ModelCost) -> None:
    """Set cost data for a model already in the database.

    Looks up the model and updates its cost field. Raises if
    the model is not found in the database or custom registry.

    Args:
        model: Model name (e.g. "openai/gpt-4o")
        cost: ModelCost with pricing per million tokens.
    """
    info = get_model_info(model)
    if info is None:
        raise ValueError(f"Model '{model}' not found.")
    if model not in _custom_models:
        _cost_only_models.add(model)
    _custom_models[model] = info.model_copy(update={"cost": cost})
    _result_cache.clear()


def clear_model_info_cache() -> None:
    """Clear registered model info and memoized lookups.

    This is primarily useful for testing: after calling this function, models
    registered with set_model_info() / set_model_cost() are gone and lookups
    are recomputed.

    The built-in database read from disk is deliberately kept. Nothing mutates
    it (set_model_info and set_model_cost both write to the custom registry,
    the latter via model_copy), so re-reading it yields the same data at a cost
    of ~0.2s per call — which an autouse fixture pays once per test.
    """
    _cost_only_models.clear()
    _custom_models.clear()
    _result_cache.clear()
