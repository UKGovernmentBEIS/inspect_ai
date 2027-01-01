"""Tests for GoogleGenAIAPI model-name feature detection, focused on is_latest().

is_latest() recognizes Google predeployment/codename models (names matching no
known family) as the current frontier, mirroring the OpenAI provider's
is_latest_model() and the Anthropic provider's unlisted releases. Folding it
into is_gemini() means a codename gets full frontier behavior (thinking config,
native tools), and input_tokens_name() aliases unknown names to the current
frontier so the context window (compaction) resolves correctly.
"""

import logging

import pytest
from google.genai.types import ThinkingLevel

from inspect_ai.model import GenerateConfig, ModelInfo, get_model, set_model_info
from inspect_ai.model._model_info import (
    clear_model_info_cache,
    get_model_input_tokens,
)
from inspect_ai.model._providers._google_reasoning import (
    gemini_3_plus,
    gemini_has_thinking_config,
    gemini_is_latest,
    gemini_thinking_budget,
    gemini_thinking_level,
    gemini_thinking_only,
    is_gemini,
)
from inspect_ai.model._providers.google import GoogleGenAIAPI


def _api(model_name: str) -> GoogleGenAIAPI:
    vertex = model_name.startswith("vertex/")
    return GoogleGenAIAPI(
        model_name=model_name,
        base_url=None,
        api_key="test-key",
        project="test-project" if vertex else None,
        location="us-central1" if vertex else None,
    )


# Known families and non-generative models must NOT be treated as latest.
KNOWN_MODELS = [
    "gemini-1.5-pro",
    "gemini-1.5-flash",
    "gemini-2.0-flash",
    "gemini-2.5-flash",
    "gemini-2.5-pro",
    "gemini-3-pro",
    "gemini-3.5-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.6-flash",
    "gemini-3.7-flash",
    "gemini-3.8-flash",
    "gemini-4-argon",
    "gemini-4-carbon",
    "gemini-4-hydrogen",
    "gemini-4-neon",
    "gemini-helium",
]

NON_GENERATIVE_MODELS = [
    "text-embedding-004",
    "imagen-3.0-generate-002",
    "veo-2.0",
    "gemma-3-27b-it",
    "learnlm-2.0-flash",
]

# Codename / predeployment names matching no known family.
CODENAME_MODELS = [
    "foo-bar-22",
    "jellyfish",
    "bluejay-preview",
    "summit-2026",
]


@pytest.mark.parametrize("model_name", KNOWN_MODELS + NON_GENERATIVE_MODELS)
def test_known_models_not_latest(model_name: str) -> None:
    assert _api(model_name).is_latest() is False


@pytest.mark.parametrize("model_name", NON_GENERATIVE_MODELS)
def test_non_generative_models_not_gemini(model_name: str) -> None:
    assert _api(model_name).is_gemini() is False


@pytest.mark.parametrize("model_name", CODENAME_MODELS)
def test_codename_models_are_latest(model_name: str) -> None:
    api = _api(model_name)
    assert api.is_latest() is True
    # folded into is_gemini(), so frontier behavior follows transitively
    # (thinking config, native web search / code execution, mixed tools)
    assert api.is_gemini() is True
    assert api.is_gemini_3_plus() is True
    assert api.is_gemini_thinking() is True
    # codename has no "-pro"/"flash" substring
    assert api.is_gemini_thinking_only() is False
    assert api.supports_minimal_thinking() is False


def test_pro_codename_is_thinking_only() -> None:
    assert _api("orion-pro-preview").is_gemini_thinking_only() is True


@pytest.mark.parametrize(
    "model_name,expected",
    [
        ("gemini-3-flash-preview", True),
        ("gemini-3.5-flash", True),
        ("gemini-3.6-flash", True),
        ("gemini-3.7-flash", False),
        ("gemini-3.8-flash", False),
        ("gemini-4-flash", False),
        ("gemini-4-argon", False),
        ("vertex/gemini-4-argon", False),
        ("gemini-4-carbon", False),
        ("vertex/gemini-4-carbon", False),
        ("gemini-4-hydrogen", False),
        ("gemini-4-neon", False),
        ("gemini-helium", True),
        ("vertex/gemini-helium", True),
        ("gemini-4-helium", True),
        ("vertex/gemini-4-helium", True),
        ("gemini-3.1-flash-lite", True),
        ("gemini-3.1-flash-lite-preview", True),
        ("gemini-3.5-flash-lite", True),
        ("gemini-3-flash-lite", False),
        ("gemini-3.6-flash-lite", False),
        ("gemini-2.5-flash-lite", False),
        ("gemini-4-flash-lite", False),
        ("gemini-3-pro", False),
        ("gemini-3.1-pro-preview", False),
        ("gemini-2.5-flash", False),
        ("vertex/gemini-3.8-flash", False),
        ("vertex/gemini-3.6-flash", True),
        # unverified: version-less names and vertex resource paths whose
        # project id happens to look like a version
        ("gemini-flash-latest", False),
        ("gemini-flash-lite-latest", False),
        ("nimbus-flash-preview", False),
        ("nimbus-flash-lite-preview", False),
        ("satellite-flash-preview", False),
        ("vertex/some-flash-lite-endpoint", False),
        (
            "vertex/projects/gemini-3-research/locations/us-central1/publishers/google/models/gemini-3.8-flash",
            False,
        ),
        (
            "vertex/projects/gemini-3-research/locations/us-central1/publishers/google/models/gemini-3.6-flash",
            True,
        ),
        (
            "vertex/projects/my-flash-experiments/locations/us-central1/publishers/google/models/gemini-3-pro",
            False,
        ),
        (
            "vertex/projects/flash-lite-team/locations/us-central1/publishers/google/models/gemini-3.6-flash",
            True,
        ),
        (
            "vertex/projects/flash-lite-team/locations/us-central1/publishers/google/models/gemini-4-argon",
            False,
        ),
    ],
)
def test_supports_minimal_thinking(model_name: str, expected: bool) -> None:
    assert _api(model_name).supports_minimal_thinking() is expected


@pytest.mark.parametrize(
    "model_name,expected",
    [
        ("gemini-4-argon", (4,)),
        ("gemini-4-carbon", (4,)),
        ("gemini-4-hydrogen", (4,)),
        ("gemini-4-neon", (4,)),
        ("gemini-helium", None),
        ("gemini-3.8-flash", (3, 8)),
        ("gemini-3-pro", (3,)),
        ("gemini-2.5-flash-lite", (2, 5)),
        ("gemini-3.1-pro-preview", (3, 1)),
        ("nimbus-flash-preview", None),
        ("gemini-flash-latest", None),
        (
            "vertex/projects/gemini-3-research/publishers/google/models/gemini-3.8-flash",
            (3, 8),
        ),
        (
            "vertex/projects/gemini-3-research/publishers/google/models/gemini-4-argon",
            (4,),
        ),
    ],
)
def test_gemini_version(model_name: str, expected: tuple[int, ...] | None) -> None:
    assert _api(model_name).gemini_version() == expected


@pytest.mark.parametrize("model_name", CODENAME_MODELS)
def test_codename_aliases_to_frontier_context_window(model_name: str) -> None:
    # input_tokens_name() aliases to the current frontier so the context window
    # resolves correctly instead of falling back to the 128K default.
    assert _api(model_name).input_tokens_name() == "google/gemini-4-carbon"


@pytest.mark.parametrize("model_name", KNOWN_MODELS)
def test_known_model_input_tokens_name_unchanged(model_name: str) -> None:
    assert _api(model_name).input_tokens_name() == f"google/{model_name}"


def test_future_gemini_version_aliases_to_frontier() -> None:
    # a gemini-named model not yet in the model-info database gets frontier
    # treatment via is_gemini_3_plus() and the DB-miss alias (but is not a
    # "latest" codename)
    api = _api("gemini-4-pro")
    assert api.is_latest() is False
    assert api.is_gemini_3_plus() is True
    # unverified Pro names keep the fail-safe (thinking cannot be disabled)
    assert api.is_gemini_thinking_only() is True
    assert api.input_tokens_name() == "google/gemini-4-carbon"


def test_latest_scoped_to_dev_endpoint() -> None:
    # vertex custom endpoints/deployments have arbitrary names that say
    # nothing about the model behind them
    api = _api("vertex/some-partner-endpoint")
    assert api.is_latest() is False
    assert api.is_gemini() is False


def test_codename_context_window_resolves() -> None:
    model = get_model("google/foo-bar-22", api_key="test-key")
    assert get_model_input_tokens(model) == 1048576


@pytest.mark.parametrize(
    "family,effort,expected",
    [
        ("gemini-3.6-flash", "minimal", "minimal"),
        ("gemini-3.1-flash-lite", "minimal", "minimal"),
        ("gemini-3-pro", "minimal", "low"),
        ("gemini-3.7-flash", "minimal", "low"),
        ("gemini-4-argon", "minimal", "low"),
        ("gemini-4-argon", "low", "low"),
        ("gemini-4-argon", "medium", "medium"),
        ("gemini-4-argon", "high", "high"),
        ("gemini-4-argon", "xhigh", "high"),
        ("gemini-4-argon", "max", "high"),
        ("gemini-4-argon", "none", None),
        ("gemini-4-carbon", "minimal", "low"),
        ("gemini-4-carbon", "low", "low"),
        ("gemini-4-carbon", "medium", "medium"),
        ("gemini-4-carbon", "high", "high"),
        ("gemini-4-carbon", "max", "high"),
        ("gemini-4-carbon", "none", None),
        ("gemini-4-carbon", "xhigh", "high"),
        ("gemini-4-hydrogen", "minimal", "low"),
        ("gemini-4-hydrogen", "low", "low"),
        ("gemini-4-hydrogen", "medium", "medium"),
        ("gemini-4-hydrogen", "high", "high"),
        ("gemini-4-hydrogen", "xhigh", "xhigh"),
        ("gemini-4-hydrogen", "max", "xhigh"),
        ("gemini-4-hydrogen", "none", None),
        (
            "projects/my-project/locations/us-central1/publishers/google/models/gemini-4-hydrogen",
            "xhigh",
            "xhigh",
        ),
        ("gemini-4-neon", "minimal", "low"),
        ("gemini-4-neon", "low", "low"),
        ("gemini-4-neon", "medium", "medium"),
        ("gemini-4-neon", "high", "high"),
        ("gemini-4-neon", "xhigh", "xhigh"),
        ("gemini-4-neon", "max", "xhigh"),
        ("gemini-4-neon", "none", None),
        (
            "projects/my-project/locations/us-central1/publishers/google/models/gemini-4-neon",
            "xhigh",
            "xhigh",
        ),
        ("gemini-helium", "minimal", "minimal"),
        ("gemini-helium", "low", "low"),
        ("gemini-helium", "medium", "medium"),
        ("gemini-helium", "high", "high"),
        ("gemini-helium", "xhigh", "xhigh"),
        ("gemini-helium", "max", "xhigh"),
        ("gemini-helium", "none", None),
        (
            "projects/my-project/locations/us-central1/publishers/google/models/gemini-helium",
            "xhigh",
            "xhigh",
        ),
        ("nimbus-preview", "minimal", "low"),
        ("gemini-3-pro", "low", "low"),
        ("gemini-3-pro", "medium", "medium"),
        ("gemini-3-pro", "high", "high"),
        ("gemini-3-pro", "xhigh", "high"),
        ("nimbus-preview", "xhigh", "xhigh"),
        ("nimbus-preview", "max", "xhigh"),
        ("gemini-4-helium", "minimal", "minimal"),
        ("gemini-4-helium", "none", None),
        ("gemini-4-helium", "xhigh", "xhigh"),
        ("gemini-4-helium", "max", "xhigh"),
        ("gemini-4-example", "max", "xhigh"),
        ("gemini-5-example", "xhigh", "xhigh"),
        ("gemini-example-preview", "xhigh", "xhigh"),
        ("gemini-3.8-flash", "xhigh", "high"),
        ("gemini-flash-latest", "xhigh", "high"),
        ("gemini-flash-lite-latest", "xhigh", "high"),
        ("gemini-pro-latest", "max", "high"),
        ("gemini-4-neon-latest", "xhigh", "xhigh"),
        ("gemini-4-carbon-001", "xhigh", "high"),
        ("gemini-4-argon-preview", "max", "high"),
        ("gemini-4-carbonate", "xhigh", "xhigh"),
        ("gemini-4-watts", "max", "xhigh"),
        ("gemini-4-example-tts", "max", "high"),
        ("gemini-4-neon-tts", "max", "high"),
        ("tuned-gemini-4-carbon", "xhigh", "high"),
        ("gemini-5-example-gemini-4-carbon", "xhigh", "xhigh"),
        ("gemini-nano-banana-2.1", "xhigh", "high"),
        ("gemini-nano-banana-3", "xhigh", "high"),
        ("gemini-robotics-er-2-preview", "max", "high"),
        ("gemini-robotics-er-1.5-preview", "xhigh", "high"),
        (
            "projects/my-project/locations/us-central1/publishers/google/models/gemini-4-example",
            "xhigh",
            "xhigh",
        ),
        (
            "projects/my-project/locations/us-central1/publishers/google/models/gemini-4-carbon",
            "xhigh",
            "high",
        ),
        ("gemini-3-pro", "none", None),
        ("gemini-3-pro", None, None),
    ],
)
def test_gemini_thinking_level(
    family: str, effort: str | None, expected: str | None
) -> None:
    assert gemini_thinking_level(effort, family) == expected


@pytest.mark.parametrize(
    "family,expected",
    [
        ("nimbus-preview", True),
        ("orion-pro-preview", True),
        ("gemini-3-pro", False),
        ("gemini-flash-latest", False),
        ("gemma-3-27b-it", False),
        ("text-embedding-004", False),
    ],
)
def test_gemini_is_latest(family: str, expected: bool) -> None:
    assert gemini_is_latest(family) is expected


@pytest.mark.parametrize(
    "family,thinking_config,three_plus,thinking_only",
    [
        ("gemini-1.5-pro", False, False, False),
        ("gemini-2.0-flash", False, False, False),
        ("gemini-2.5-flash", True, False, False),
        ("gemini-2.5-pro", True, False, True),
        ("gemini-3-pro", True, True, True),
        ("gemini-3.8-flash", True, True, False),
        ("gemini-3.1-pro-preview", True, True, True),
        ("gemini-4-argon", True, True, False),
        ("gemini-4-carbon", True, True, False),
        ("gemini-4-hydrogen", True, True, True),
        ("gemini-4-neon", True, True, True),
        ("gemini-helium", True, True, True),
        ("gemini-4-helium", True, True, True),
        ("gemini-4-pro", True, True, True),
        ("gemini-pro-latest", True, True, True),
        (
            "projects/my-project/locations/us-central1/publishers/google/models/gemini-4-argon",
            True,
            True,
            False,
        ),
        (
            "projects/my-project/locations/us-central1/publishers/google/models/gemini-4-hydrogen",
            True,
            True,
            True,
        ),
        (
            "projects/my-project/locations/us-central1/publishers/google/models/gemini-4-neon",
            True,
            True,
            True,
        ),
        (
            "projects/my-project/locations/us-central1/publishers/google/models/gemini-helium",
            True,
            True,
            True,
        ),
        (
            "projects/my-project/locations/us-central1/publishers/google/models/gemini-4-helium",
            True,
            True,
            True,
        ),
        (
            "projects/my-project/locations/us-central1/publishers/google/models/gemini-3.8-flash",
            True,
            True,
            False,
        ),
        ("gemini-flash-latest", True, True, False),
        ("nimbus-preview", True, True, False),
        ("orion-pro-preview", True, True, True),
    ],
)
def test_gemini_generations(
    family: str, thinking_config: bool, three_plus: bool, thinking_only: bool
) -> None:
    latest = gemini_is_latest(family)
    assert gemini_has_thinking_config(family, latest) is thinking_config
    assert gemini_3_plus(family, latest) is three_plus
    assert gemini_thinking_only(family, latest) is thinking_only


@pytest.mark.parametrize(
    "family,effort,expected",
    [
        ("gemini-2.5-flash", "high", 16000),
        ("gemini-2.5-flash", "max", 24576),
        ("gemini-2.5-flash-lite", "xhigh", 24576),
        ("gemini-2.5-pro", "max", 32000),
        ("gemini-2.5-flash", "xhigh", 24576),
        # a project id containing "-pro" does not raise the cap
        (
            "projects/my-project/locations/us-central1/publishers/google/models/gemini-2.5-flash",
            "max",
            24576,
        ),
        (
            "projects/my-project/locations/us-central1/publishers/google/models/gemini-2.5-pro",
            "max",
            32000,
        ),
        ("gemini-2.5-pro", "none", None),
        ("gemini-2.5-pro", None, None),
    ],
)
def test_gemini_thinking_budget(
    family: str, effort: str | None, expected: int | None
) -> None:
    assert gemini_thinking_budget(effort, family) == expected


def test_gemini_in_vertex_project_id_is_not_a_gemini_model() -> None:
    endpoint = "projects/gemini-lab/locations/us-central1/endpoints/1234567890"
    assert is_gemini(endpoint, latest=False) is False


VERTEX_ENDPOINT = "projects/gemini-lab/locations/us-central1/endpoints/1234567890"


@pytest.mark.parametrize(
    "config",
    [
        GenerateConfig(reasoning_effort="high"),
        GenerateConfig(reasoning_effort="none"),
        GenerateConfig(reasoning_tokens=1024),
        GenerateConfig(reasoning_tokens=0),
    ],
)
def test_vertex_endpoint_warns_once_when_reasoning_is_ignored(
    config: GenerateConfig,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("inspect_ai._util.logger._warned", [])
    other = VERTEX_ENDPOINT.replace("1234567890", "42")
    with caplog.at_level(logging.WARNING):
        for name in (VERTEX_ENDPOINT, other, VERTEX_ENDPOINT):
            assert _api(f"vertex/{name}").chat_thinking_config(config) is None
    warned = [r.getMessage() for r in caplog.records]
    assert len(warned) == 2
    for name, message in zip((VERTEX_ENDPOINT, other), warned):
        assert "Ignoring reasoning_effort and reasoning_tokens" in message
        assert f'set_model_info("google/{name}", ModelInfo(family=' in message


@pytest.mark.parametrize(
    "model_name,config",
    [
        (f"vertex/{VERTEX_ENDPOINT}", GenerateConfig()),
        ("vertex/gemini-2.0-flash", GenerateConfig(reasoning_effort="high")),
        ("vertex/gemini-3.6-flash", GenerateConfig(reasoning_effort="high")),
        ("text-embedding-004", GenerateConfig(reasoning_effort="high")),
    ],
)
def test_vertex_endpoint_warning_not_logged_otherwise(
    model_name: str,
    config: GenerateConfig,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("inspect_ai._util.logger._warned", [])
    with caplog.at_level(logging.WARNING):
        _api(model_name).chat_thinking_config(config)
    assert caplog.records == []


def test_vertex_endpoint_family_from_the_warning_restores_thinking(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("inspect_ai._util.logger._warned", [])
    set_model_info(f"google/{VERTEX_ENDPOINT}", ModelInfo(family="gemini-3.6-flash"))
    try:
        with caplog.at_level(logging.WARNING):
            config = _api(f"vertex/{VERTEX_ENDPOINT}").chat_thinking_config(
                GenerateConfig(reasoning_effort="high")
            )
    finally:
        clear_model_info_cache()
    assert config is not None
    assert config.thinking_level == ThinkingLevel.HIGH
    assert caplog.records == []


@pytest.mark.parametrize(
    "project",
    [
        "my-project",
        "gemini-1.5-lab",
        "gemini-2.0-lab",
        "gemini-2.5-lab",
        "gemini-3-lab",
    ],
)
def test_vertex_project_id_does_not_set_the_generation(project: str) -> None:
    path = f"projects/{project}/locations/us-central1/publishers/google/models"
    api = _api(f"vertex/{path}/gemini-4-example")
    assert api.is_gemini_3() is False
    config = api.chat_thinking_config(GenerateConfig(reasoning_effort="xhigh"))
    assert config is not None
    assert config.thinking_level == ThinkingLevel.XHIGH
    assert config.thinking_budget is None
